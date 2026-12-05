import pytest

from defuse import log
from tests.conftest import Logs


def test_alert_outside_a_batch_is_sent_at_once(logs: Logs) -> None:
    log.alert("one")
    assert [a["message"] for a in logs.alerts] == ["one"]


def test_single_batched_alert_is_sent_unchanged(logs: Logs) -> None:
    with log.batched_alerts():
        log.alert("one", sku="A")
        assert logs.alerts == []
    assert [(a["message"], a["sku"], a["severity"]) for a in logs.alerts] == [
        ("one", "A", "WARNING")
    ]


def test_batched_alerts_become_one_line(logs: Logs) -> None:
    with log.batched_alerts():
        log.alert("one", sku="A")
        log.alert("two")
    [line] = logs.alerts
    assert line["message"] == "2 alerts: one | two"
    assert line["alerts"] == [{"message": "one", "sku": "A"}, {"message": "two"}]


def test_critical_alert_is_never_held(logs: Logs) -> None:
    with log.batched_alerts():
        log.alert("killed", critical=True)
        assert [a["severity"] for a in logs.alerts] == ["CRITICAL"]
        log.alert("warn")
    assert [a["message"] for a in logs.alerts] == ["killed", "warn"]


def _crash_after_alert() -> None:
    with log.batched_alerts():
        log.alert("before the crash")
        raise RuntimeError


def test_held_alerts_are_sent_even_on_error(logs: Logs) -> None:
    with pytest.raises(RuntimeError):
        _crash_after_alert()
    assert [a["message"] for a in logs.alerts] == ["before the crash"]
    log.alert("after")  # the batch is closed
    assert len(logs.alerts) == 2


def test_no_alert_no_line(logs: Logs) -> None:
    with log.batched_alerts():
        log.info("routine")
    assert logs.alerts == []
