"""tools/tfvars.py: the deploy/terraform.tfvars format, parsed and rendered."""

from pathlib import Path
from typing import Any

import pytest

import tfvars

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy" / "terraform.tfvars.example"
SLACK = "projects/my-sandbox-123/notificationChannels/111"
CHAT = "projects/my-sandbox-123/notificationChannels/222"


def test_parse_tfvars_reads_the_example_file() -> None:
    values = tfvars.parse_tfvars(EXAMPLE.read_text())
    assert values == {
        "project_id": "my-project-id",
        "monthly_budget": 50,
        "action": "DISABLE_BILLING",
        "alert_emails": ["me@example.com"],
    }


def test_parse_tfvars_ignores_commented_assignments() -> None:
    text = (
        '# project_id = "commented"\n'
        'project_id     = "my-sandbox-123"\n'
        "monthly_budget = 50\n"
        '  region = "europe-west1"\n'
        '# region = "us-east1"\n'
    )
    assert tfvars.parse_tfvars(text) == {
        "project_id": "my-sandbox-123",
        "monthly_budget": 50,
        "region": "europe-west1",
    }


def test_parse_tfvars_handles_lists_comments_and_literals() -> None:
    text = """
    // comment
    alert_emails = [
      "a@example.com", # first
      "b@example.com",
    ]
    /* block
       comment */
    monthly_budget = 12.5
    anti_burst_enabled = false
    billing_account = null
    labels_note = "quote \\" and $${not_interpolated}"
    """
    assert tfvars.parse_tfvars(text) == {
        "alert_emails": ["a@example.com", "b@example.com"],
        "monthly_budget": 12.5,
        "anti_burst_enabled": False,
        "billing_account": None,
        "labels_note": 'quote " and ${not_interpolated}',
    }


def test_parse_tfvars_reads_maps() -> None:
    text = """
    notification_channels = {
      all         = ["projects/p/notificationChannels/1"]
      "kill_switch": ["projects/p/notificationChannels/2", "projects/p/notificationChannels/3"],
    }
    """
    assert tfvars.parse_tfvars(text) == {
        "notification_channels": {
            "all": ["projects/p/notificationChannels/1"],
            "kill_switch": [
                "projects/p/notificationChannels/2",
                "projects/p/notificationChannels/3",
            ],
        }
    }


@pytest.mark.parametrize(
    "text",
    [
        'labels = { team = "x"',
        "labels = { 5 = 1 }",
        "monthly_budget = var.x * 2",
        "monthly_budget =",
        'alert_emails = ["a"',
        "= 5",
    ],
)
def test_parse_tfvars_refuses_what_it_cannot_read(text: str) -> None:
    with pytest.raises(tfvars.TfvarsError):
        tfvars.parse_tfvars(text)


def test_hcl_values() -> None:
    assert tfvars.hcl(50.0) == "50"
    assert tfvars.hcl(0.05) == "0.05"
    assert tfvars.hcl(True) == "true"
    assert tfvars.hcl(None) == "null"
    assert tfvars.hcl('a"${b}') == '"a\\"$${b}"'
    assert tfvars.hcl({"a b": 1}) == '{ "a b" = 1 }'
    assert tfvars.assignment("m", {"a b": 1, "c": 2}) == 'm = {\n  "a b" = 1\n  c     = 2\n}'
    assert tfvars.assignment("m", {}) == "m = {  }"
    assert tfvars.fmt_number(100_000.0) == "100000"
    assert tfvars.fmt_number(12.5) == "12.5"


def all_values(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "project_id": "my-sandbox-123",
        "monthly_budget": 12.5,
        "action": "SHUTDOWN",
        "alert_emails": ["a@example.com", "b@example.com"],
        "notification_channels": {"all": [SLACK], "silence": [CHAT]},
        "region": "europe-west1",
        "billing_account": "0123AB-4567CD-89EF01",
        "anti_burst_enabled": False,
        "anti_burst_monthly_percent": None,
        "anti_burst_rolling_limit": 5,
        "anti_burst_rolling_hours": 12,
        "api_calls_limit": 100_000,
        "api_calls_window_hours": 2,
        "api_calls_action": "KILL",
        "unpriced_action": "KILL",
        "update_check_enabled": False,
        "x": 1,
    }
    return values | overrides


def test_render_then_parse_round_trips() -> None:
    values = all_values()
    text = tfvars.render_tfvars(values, "EUR")
    assert tfvars.parse_tfvars(text) == values
    assert text.startswith(tfvars.HEADER + "\n\n# Project to protect.\n")
    assert "in the billing account currency (EUR)" in text
    assert "# SHUTDOWN: unlinks billing, then DELETES the project" in text
    assert 'alert_emails = ["a@example.com", "b@example.com"]' in text
    assert "# Kept from the previous file.\nx = 1\n" in text
    assert (
        f'notification_channels = {{\n  all     = ["{SLACK}"]\n  silence = ["{CHAT}"]\n}}\n' in text
    )
    assert "# Extra alert channels (Slack" in text
    assert "# API call guard: successful Google API requests" in text
    # Every known variable sits under its own comment, none under "Kept from".
    assert "# Monthly window: act when the estimate for the billing month" in text
    assert "anti_burst_monthly_percent = null\n\n# Rolling window" in text
    assert "(nothing is sent or installed).\nupdate_check_enabled = false\n" in text
    assert all(len(line) <= 88 for line in text.splitlines())


def test_render_writes_only_the_variables_given() -> None:
    text = tfvars.render_tfvars({"project_id": "my-sandbox-123", "monthly_budget": 50})
    assert "monthly_budget = 50\n" in text
    assert "currency." in text  # no currency known: none named
    assert "action =" not in text
    assert "Kept from the previous file" not in text


def test_every_variable_has_a_comment() -> None:
    commented = [name for names, _ in tfvars.comments({}, "") for name in names]
    assert commented == list(tfvars.VARIABLES)
    assert set(tfvars.DEFAULTS) == set(tfvars.VARIABLES) - set(tfvars.REQUIRED)
