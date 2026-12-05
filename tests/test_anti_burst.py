from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from defuse.anti_burst import AntiBurst, money
from defuse.config import Action, GuardAction, Settings
from defuse.families import Family
from defuse.pricing import Sku, Tier
from defuse.state import CatalogSnapshot, State
from defuse.usage import Series
from tests.conftest import Logs, MemoryStore

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)

FAMILY = Family(name="reads", service_id="SVC", matches=lambda d: d.startswith("Reads"), metric="m")
OTHER = Family(name="other", service_id="SVC", matches=lambda d: d.startswith("Other"), metric="m2")


def sku(sku_id: str, description: str, unit_price: float) -> Sku:
    return Sku(sku_id, description, ("global",), "count", 1, (Tier(0, unit_price),))


class FakeUsage:
    def __init__(self, usage: dict[str, list[Series]], broken: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.usage = usage
        self.broken = broken
        self.api_windows: list[float] = []

    def api_calls(self, start: datetime, now: datetime) -> list[Series]:
        if "api_calls" in self.broken:
            raise RuntimeError("monitoring down")
        self.api_windows.append((now - start).total_seconds() / 3600)
        return self.usage.get("api_calls", [])

    def between(self, family: Family, start: datetime, now: datetime) -> list[Series]:
        if family.name in self.broken:
            raise RuntimeError("monitoring down")
        # Usage keyed by family, or by "family@hours" for windows starting `hours` ago.
        hours = (now - start).total_seconds() / 3600
        return self.usage.get(f"{family.name}@{hours:g}", self.usage.get(family.name, []))


class FakeKillSwitch:
    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.missing: list[str] | Exception = []

    def missing_permissions(self) -> list[str]:
        if isinstance(self.missing, Exception):
            raise self.missing
        return self.missing

    def trigger(self, reason: str) -> str:
        self.reasons.append(reason)
        return "done"


class FakeCatalog:
    def __init__(self, skus: list[Sku]) -> None:
        self.skus = skus
        self.calls = 0
        self.fail = False

    def __call__(self, service_id: str, currency: str) -> Iterable[Sku]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("catalog API down")
        return list(self.skus)


def make(
    store: MemoryStore,
    usage: dict[str, list[Series]],
    *,
    skus: list[Sku] | None = None,
    action: Action = Action.DISABLE_BILLING,
    families: tuple[Family, ...] = (FAMILY,),
    broken: set[str] | None = None,
    monthly_percent: float | None = 100.0,
    rolling_limit: float | None = None,
    api_calls_limit: float | None = None,
    api_calls_action: GuardAction = GuardAction.ALERT,
    unpriced_action: GuardAction = GuardAction.ALERT,
) -> tuple[AntiBurst, FakeKillSwitch, FakeCatalog]:
    settings = Settings(
        project_id="p",
        action=action,
        monthly_budget=10,
        currency="USD",
        anti_burst_monthly_percent=monthly_percent,
        anti_burst_rolling_limit=rolling_limit,
        anti_burst_rolling_hours=24,
        api_calls_limit=api_calls_limit,
        api_calls_window_hours=2,
        api_calls_action=api_calls_action,
        unpriced_action=unpriced_action,
    )
    kill_switch = FakeKillSwitch()
    catalog = FakeCatalog(
        skus if skus is not None else [sku("A", "Reads Iowa", 1e-6), sku("B", "Reads Paris", 2e-6)]
    )
    guard = AntiBurst(
        settings=settings,
        state=State(store),
        usage=FakeUsage(usage, broken or set()),  # type: ignore[arg-type]
        kill_switch=kill_switch,  # type: ignore[arg-type]
        fetch_skus=catalog,
        families=families,
    )
    return guard, kill_switch, catalog


def test_under_limit(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(store, {"reads": [Series({}, 1_000_000)]})
    report = guard.run(NOW)
    [window] = report["windows"]
    assert window["window"] == "monthly"
    # Upper bound: priced with the most expensive matching SKU (Paris).
    assert window["estimated_cost"] == 2.0
    assert window["lines"][0]["sku"] == "B"
    assert not report["exceeded"]
    assert kill_switch.reasons == []
    assert logs.alerts == []


def test_over_limit_triggers(store: MemoryStore) -> None:
    guard, kill_switch, _ = make(store, {"reads": [Series({}, 5_000_000)]})
    assert guard.run(NOW)["exceeded"]
    assert len(kill_switch.reasons) == 1
    assert "(month to date) 10.00 USD >= limit 10.00 USD" in kill_switch.reasons[0]


def test_action_none_alerts_once_a_month(store: MemoryStore) -> None:
    guard, kill_switch, _ = make(store, {"reads": [Series({}, 5_000_000)]}, action=Action.NONE)
    guard.run(NOW)
    guard.run(NOW + timedelta(minutes=5))
    assert len(kill_switch.reasons) == 1
    guard.run(datetime(2027, 1, 2, tzinfo=UTC))
    assert len(kill_switch.reasons) == 2


def test_unpriced_usage_alerts_once_a_month(store: MemoryStore, logs: Logs) -> None:
    guard, _, _ = make(
        store,
        {"reads": [Series({"model": "x"}, 10)]},
        skus=[sku("C", "Other", 1.0)],
        families=(FAMILY, OTHER),
    )
    guard.run(NOW)
    guard.run(NOW + timedelta(minutes=5))
    unpriced = [a for a in logs.alerts if "cannot price" in a["message"]]
    assert len(unpriced) == 1
    assert unpriced[0]["labels"] == {"model": "x"}
    # And the empty family is reported as a broken rule.
    assert any("No SKU matches family reads" in e["message"] for e in logs.errors)


def test_unpriced_usage_kill_runs_the_action(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(
        store,
        # "other" has no SKU in the catalog: its usage cannot be priced.
        {"reads": [Series({}, 1)], "other": [Series({"model": "x"}, 10)]},
        skus=[sku("A", "Reads Iowa", 1e-6)],
        families=(FAMILY, OTHER),
        rolling_limit=100,  # two windows see the same usage: one trigger only
        unpriced_action=GuardAction.KILL,
    )
    report = guard.run(NOW)
    assert report["exceeded"]
    assert report["unpriced"] == [{"family": "other", "labels": {"model": "x"}, "usage": 10}]
    [reason] = kill_switch.reasons
    assert "cannot price" in reason
    assert "other {'model': 'x'} (10)" in reason
    assert not [a for a in logs.alerts if "cannot price" in a["message"]]


def test_unpriced_usage_kill_with_action_none_only_alerts(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(
        store,
        {"reads": [Series({"model": "x"}, 10)]},
        skus=[sku("C", "Other", 1.0)],
        families=(FAMILY, OTHER),
        action=Action.NONE,
        unpriced_action=GuardAction.KILL,
    )
    report = guard.run(NOW)
    guard.run(NOW + timedelta(minutes=5))
    assert not report["exceeded"]
    assert kill_switch.reasons == []
    assert len([a for a in logs.alerts if "cannot price" in a["message"]]) == 1


def test_window_kill_skips_unpriced_check(store: MemoryStore) -> None:
    guard, kill_switch, _ = make(
        store,
        {"reads": [Series({}, 5_000_000)], "other": [Series({"model": "x"}, 1)]},
        families=(FAMILY, OTHER),
        skus=[sku("A", "Reads Iowa", 2e-6)],
        unpriced_action=GuardAction.KILL,
    )
    guard.run(NOW)
    assert len(kill_switch.reasons) == 1
    assert "anti-burst estimate" in kill_switch.reasons[0]


def test_catalog_is_cached_between_refreshes(store: MemoryStore) -> None:
    guard, _, catalog = make(store, {})
    guard.run(NOW)
    guard.run(NOW + timedelta(hours=1))
    assert catalog.calls == 1
    guard.run(NOW + timedelta(hours=7))
    assert catalog.calls == 2


def test_catalog_refresh_reports_changes(store: MemoryStore, logs: Logs) -> None:
    guard, _, catalog = make(store, {})
    guard.run(NOW)
    catalog.skus = [sku("A", "Reads Iowa", 1.5e-6), sku("D", "Reads Tokyo", 1e-6)]
    guard.run(NOW + timedelta(hours=7))

    [change] = store.collections["sku_changes"]
    assert change["new"] == ["D"]
    assert change["removed"] == ["B"]
    assert [r["sku"] for r in change["repriced"]] == ["A"]
    # Logged, never e-mailed: price churn would train users to ignore alerts.
    assert logs.alerts == []
    assert logs.errors == []
    [line] = [e for e in logs.entries if e["message"].startswith("Catalog changed")]
    assert line["severity"] == "WARNING"  # a SKU was removed
    assert line["changes"]["removed"] == ["B"]


def test_catalog_repricing_alone_is_logged_as_info(store: MemoryStore, logs: Logs) -> None:
    guard, _, catalog = make(store, {})
    guard.run(NOW)
    catalog.skus = [sku("A", "Reads Iowa", 1.5e-6), sku("B", "Reads Paris", 2e-6)]
    guard.run(NOW + timedelta(hours=7))
    [line] = [e for e in logs.entries if e["message"].startswith("Catalog changed")]
    assert (line["severity"], logs.alerts, logs.errors) == ("INFO", [], [])
    assert len(store.collections["sku_changes"]) == 1


def test_catalog_failure_falls_back_to_cache(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, catalog = make(store, {"reads": [Series({}, 5_000_000)]})
    guard.run(NOW)
    catalog.fail = True
    assert guard.run(NOW + timedelta(hours=7))["exceeded"]
    assert len(kill_switch.reasons) == 2
    assert any("Catalog refresh failed" in e["message"] for e in logs.errors)


def test_catalog_failure_without_cache_raises(store: MemoryStore) -> None:
    guard, _, catalog = make(store, {})
    catalog.fail = True
    with pytest.raises(RuntimeError):
        guard.run(NOW)


def test_currency_change_forces_refresh(store: MemoryStore) -> None:
    State(store).save_catalog(CatalogSnapshot(NOW, "EUR", {"reads": [sku("A", "Reads", 1.0)]}))
    guard, _, catalog = make(store, {})
    guard.run(NOW)
    assert catalog.calls == 1


def test_broken_family_does_not_blind_the_others(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(
        store,
        {"other": [Series({}, 20)]},
        skus=[sku("A", "Reads", 1.0), sku("C", "Other", 1.0)],
        families=(FAMILY, OTHER),
        broken={"reads"},
    )
    assert guard.run(NOW)["windows"][0]["estimated_cost"] == 20
    assert kill_switch.reasons
    assert any("Cannot read usage for reads" in e["message"] for e in logs.errors)


def test_firestore_outage_does_not_disable_the_guard(logs: Logs) -> None:
    class DownStore(MemoryStore):
        def get(self, key: str) -> dict[str, Any] | None:
            raise RuntimeError("firestore down")

        def set(self, key: str, data: dict[str, Any]) -> None:
            raise RuntimeError("firestore down")

    guard, kill_switch, _ = make(
        DownStore(), {"reads": [Series({}, 5_000_000)]}, action=Action.NONE
    )
    assert guard.run(NOW)["exceeded"]
    assert kill_switch.reasons  # fail open: alert rather than stay silent


def test_monthly_alerts_follow_the_billing_month(store: MemoryStore) -> None:
    """00:05 UTC on 1 Dec is still November in Pacific time."""
    guard, kill_switch, _ = make(store, {"reads": [Series({}, 5_000_000)]}, action=Action.NONE)
    guard.run(datetime(2026, 12, 1, 0, 5, tzinfo=UTC))  # November overrun
    guard.run(datetime(2026, 12, 20, tzinfo=UTC))  # December overrun: must alert again
    assert len(kill_switch.reasons) == 2


def test_cache_in_another_currency_is_never_used(store: MemoryStore) -> None:
    State(store).save_catalog(CatalogSnapshot(NOW, "EUR", {"reads": [sku("A", "Reads", 1.0)]}))
    guard, _, catalog = make(store, {})
    catalog.fail = True
    with pytest.raises(RuntimeError):
        guard.run(NOW)


def test_rolling_window_only(store: MemoryStore) -> None:
    # 3 USD in the last 24h, 50 USD this month: only the last 24h are watched.
    usage = {"reads@24": [Series({}, 1_500_000)], "reads": [Series({}, 25_000_000)]}
    guard, kill_switch, _ = make(store, usage, monthly_percent=None, rolling_limit=3)
    report = guard.run(NOW)
    assert [w["window"] for w in report["windows"]] == ["rolling"]
    assert report["windows"][0]["start"] == (NOW - timedelta(hours=24)).isoformat()
    assert report["exceeded"]
    assert "(last 24h) 3.00 USD >= limit 3.00 USD" in kill_switch.reasons[0]


def test_both_windows_first_exceeded_wins(store: MemoryStore) -> None:
    # Month under its 10 USD limit, but a burst of 4 USD in the last 24h.
    usage = {"reads@24": [Series({}, 2_000_000)], "reads": [Series({}, 4_000_000)]}
    guard, kill_switch, _ = make(store, usage, rolling_limit=3)
    report = guard.run(NOW)
    assert [(w["window"], w["exceeded"]) for w in report["windows"]] == [
        ("monthly", False),
        ("rolling", True),
    ]
    assert len(kill_switch.reasons) == 1


def test_both_windows_trigger_only_once(store: MemoryStore) -> None:
    guard, kill_switch, _ = make(store, {"reads": [Series({}, 5_000_000)]}, rolling_limit=3)
    report = guard.run(NOW)
    assert len(report["windows"]) == 1  # stopped after the monthly window fired
    assert len(kill_switch.reasons) == 1


def test_rolling_window_with_none_alerts_once_a_day(store: MemoryStore) -> None:
    guard, kill_switch, _ = make(
        store,
        {"reads": [Series({}, 5_000_000)]},
        action=Action.NONE,
        monthly_percent=None,
        rolling_limit=3,
    )
    guard.run(NOW)
    guard.run(NOW + timedelta(hours=1))
    assert len(kill_switch.reasons) == 1
    guard.run(NOW + timedelta(days=1))
    assert len(kill_switch.reasons) == 2


def test_rolling_window_still_checked_with_none(store: MemoryStore) -> None:
    """With NONE, a monthly overrun must not hide the rolling window."""
    guard, kill_switch, _ = make(
        store, {"reads": [Series({}, 5_000_000)]}, action=Action.NONE, rolling_limit=3
    )
    report = guard.run(NOW)
    assert [w["exceeded"] for w in report["windows"]] == [True, True]
    assert len(kill_switch.reasons) == 2


@pytest.mark.parametrize(
    ("monthly", "rolling", "hours", "message"),
    [(None, None, 24, "nothing to watch"), (100, 3, 1000, "1 to 744 hours")],
)
def test_bad_window_settings_fail_the_run(
    store: MemoryStore, monthly: float | None, rolling: float | None, hours: float, message: str
) -> None:
    guard, _, _ = make(store, {}, monthly_percent=monthly, rolling_limit=rolling)
    guard.settings = replace(guard.settings, anti_burst_rolling_hours=hours)
    with pytest.raises(ValueError, match=message):
        guard.run(NOW)


def test_all_usage_reads_failing_fails_the_run(store: MemoryStore) -> None:
    """An estimate of 0 because Monitoring is down must not look healthy."""
    guard, _, _ = make(store, {}, broken={"reads"})
    with pytest.raises(RuntimeError, match="cannot read usage"):
        guard.run(NOW)


def test_family_emptied_by_refresh_keeps_cached_prices(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, catalog = make(store, {"reads": [Series({}, 5_000_000)]})
    guard.run(NOW)
    catalog.skus = []  # catalog wording changed: the rule matches nothing
    report = guard.run(NOW + timedelta(hours=7))
    assert report["windows"][0]["estimated_cost"] == 10.0
    assert len(kill_switch.reasons) == 2
    # The one catalog change that is e-mailed (ERROR): the family's rule is broken.
    assert any("No SKU matches family reads" in e["message"] for e in logs.errors)


# --- API call guard ----------------------------------------------------------

CALLS = {
    "api_calls": [
        Series({"service": "generativelanguage.googleapis.com"}, 900),
        Series({"service": "firestore.googleapis.com"}, 80),
        Series({"service": "monitoring.googleapis.com"}, 20),
    ]
}


def test_api_calls_under_limit(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(store, CALLS, api_calls_limit=5000)
    report = guard.run(NOW)
    calls = report["api_calls"]
    assert (calls["calls"], calls["exceeded"], calls["window"]) == (1000, False, "last 2h")
    assert calls["top"][0] == {"api": "generativelanguage.googleapis.com", "calls": 900}
    assert guard.usage.api_windows == [2]  # type: ignore[attr-defined]
    assert not report["exceeded"]
    assert report["windows"]  # the cost window still runs
    assert (kill_switch.reasons, logs.alerts) == ([], [])


def test_api_calls_alert_only_never_kills(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(store, CALLS, api_calls_limit=1000)
    report = guard.run(NOW)
    guard.run(NOW + timedelta(minutes=5))
    assert report["exceeded"]
    assert kill_switch.reasons == []
    [alert] = logs.alerts  # once a day
    assert "1,000 API calls (last 2h) >= limit 1,000" in alert["message"]
    assert "generativelanguage.googleapis.com (900)" in alert["message"]
    assert report["windows"]  # costs are still estimated
    guard.run(NOW + timedelta(days=1))
    assert len(logs.alerts) == 2


def test_api_calls_kill_triggers_and_skips_costs(store: MemoryStore) -> None:
    guard, kill_switch, catalog = make(
        store, CALLS, api_calls_limit=500, api_calls_action=GuardAction.KILL
    )
    report = guard.run(NOW)
    assert report["exceeded"]
    assert report["api_calls"]["killed"]
    [reason] = kill_switch.reasons
    assert reason.startswith("1,000 API calls (last 2h) >= limit 500")
    assert report["windows"] == []
    assert catalog.calls == 0


def test_api_calls_kill_with_action_none_only_alerts(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(
        store, CALLS, api_calls_limit=500, api_calls_action=GuardAction.KILL, action=Action.NONE
    )
    guard.run(NOW)
    assert kill_switch.reasons == []
    assert len(logs.alerts) == 1


def test_api_calls_only(store: MemoryStore) -> None:
    guard, _, catalog = make(store, CALLS, monthly_percent=None, api_calls_limit=5000)
    report = guard.run(NOW)
    assert report["api_calls"]["calls"] == 1000
    assert report["windows"] == []
    assert catalog.calls == 0  # no cost window: no catalog needed


def test_api_calls_failure_does_not_stop_the_cost_windows(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(
        store, {"reads": [Series({}, 5_000_000)]}, broken={"api_calls"}, api_calls_limit=10
    )
    report = guard.run(NOW)
    assert report["api_calls"]["error"]
    assert kill_switch.reasons  # the monthly window still fired
    assert any("Cannot read API calls" in e["message"] for e in logs.errors)


def test_api_calls_failure_fails_the_run_when_alone(store: MemoryStore) -> None:
    guard, _, _ = make(store, {}, monthly_percent=None, broken={"api_calls"}, api_calls_limit=10)
    with pytest.raises(RuntimeError, match="monitoring down"):
        guard.run(NOW)


def test_bad_api_calls_window_fails_the_run(store: MemoryStore) -> None:
    guard, _, _ = make(store, {}, api_calls_limit=10)
    guard.settings = replace(guard.settings, api_calls_window_hours=0.5)
    with pytest.raises(ValueError, match="API call window must be 1 to 744 hours"):
        guard.run(NOW)


@pytest.mark.parametrize(
    ("amount", "text"),
    [(0, "0.00"), (12.345, "12.35"), (0.01, "0.01"), (0.001, "0.001"), (0.00234, "0.0023")],
)
def test_money_keeps_small_amounts_readable(amount: float, text: str) -> None:
    assert money(amount) == text


def test_cache_for_other_families_is_refreshed(store: MemoryStore) -> None:
    """After an upgrade adds a family, a fresh cache must not leave it unpriced."""
    State(store).save_catalog(CatalogSnapshot(NOW, "USD", {"other": [sku("C", "Other", 1.0)]}))
    guard, kill_switch, catalog = make(store, {"reads": [Series({}, 5_000_000)]})
    report = guard.run(NOW + timedelta(minutes=5))
    assert catalog.calls == 1
    assert report["windows"][0]["estimated_cost"] == 10.0
    assert kill_switch.reasons


def test_missing_permissions_alert_once_a_day(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(store, {})
    kill_switch.missing = ["resourcemanager.projects.deleteBillingAssignment"]
    guard.run(NOW)
    guard.run(NOW + timedelta(minutes=5))
    [alert] = logs.alerts
    assert alert["message"].startswith("Defuse could not DISABLE_BILLING p right now")
    assert "deleteBillingAssignment" in alert["message"]
    guard.run(NOW + timedelta(days=1))
    assert len(logs.alerts) == 2


def test_permission_check_failure_does_not_stop_the_guard(store: MemoryStore, logs: Logs) -> None:
    guard, kill_switch, _ = make(store, {"reads": [Series({}, 5_000_000)]})
    kill_switch.missing = RuntimeError("resource manager down")
    assert guard.run(NOW)["exceeded"]
    assert kill_switch.reasons


# --- Self-checks: blind metrics ----------------------------------------------------------

CANARY = Family(
    name="firestore_reads", service_id="SVC", matches=lambda d: d.startswith("Reads"), metric="m3"
)


def blind_alerts(logs: Logs) -> list[dict[str, Any]]:
    return [a for a in logs.alerts if "Defuse is blind" in a["message"]]


def test_canary_alerts_after_an_hour_without_firestore_reads(
    store: MemoryStore, logs: Logs
) -> None:
    guard, kill_switch, _ = make(store, {}, families=(CANARY,))
    guard.run(NOW)  # fresh deploy: metrics may simply not be there yet
    guard.run(NOW + timedelta(minutes=55))
    assert blind_alerts(logs) == []
    guard.run(NOW + timedelta(minutes=60))
    guard.run(NOW + timedelta(minutes=65))
    [alert] = blind_alerts(logs)
    assert "no Firestore read in the last hour" in alert["message"]
    assert alert["check"] == "firestore_reads"
    assert kill_switch.reasons == []  # a self-check never cuts billing


def test_canary_resets_as_soon_as_reads_come_back(store: MemoryStore, logs: Logs) -> None:
    usage: dict[str, list[Series]] = {}
    guard, _, _ = make(store, usage, families=(CANARY,))
    guard.run(NOW)
    usage["firestore_reads@1"] = [Series({}, 12)]
    guard.run(NOW + timedelta(minutes=10))
    assert store.docs["health"] == {}
    usage.clear()
    guard.run(NOW + timedelta(minutes=40))
    guard.run(NOW + timedelta(minutes=80))  # blind for 40 minutes only
    assert blind_alerts(logs) == []


def test_canary_failure_does_not_stop_the_run(store: MemoryStore, logs: Logs) -> None:
    guard, _, _ = make(store, {}, families=(CANARY, FAMILY), broken={"firestore_reads"})
    report = guard.run(NOW)
    assert report["windows"]
    assert any("Firestore canary" in e["message"] for e in logs.errors)


def test_api_call_guard_alerts_when_it_sees_no_call_at_all(store: MemoryStore, logs: Logs) -> None:
    usage = {"api_calls": [Series({"service": "firestore.googleapis.com"}, 0)]}
    guard, _, _ = make(store, usage, monthly_percent=None, api_calls_limit=1000)
    guard.run(NOW)
    guard.run(NOW + timedelta(hours=1))
    [alert] = blind_alerts(logs)
    assert "API call guard is blind" in alert["message"]
    usage["api_calls"] = [Series({"service": "firestore.googleapis.com"}, 150)]
    guard.run(NOW + timedelta(hours=2))
    assert store.docs["health"] == {}
