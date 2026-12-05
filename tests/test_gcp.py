"""tools/gcp.py: the helpers shared by the tools."""

import json

import pytest

import gcp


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


def test_api_error_parse_reads_status_and_reasons() -> None:
    body = {
        "error": {
            "message": "Vertex AI API has not been used",
            "status": "PERMISSION_DENIED",
            "details": [{"reason": "SERVICE_DISABLED"}],
        }
    }
    error = gcp.ApiError.parse(403, json.dumps(body))
    assert error.reasons == {"PERMISSION_DENIED", "SERVICE_DISABLED"}
    assert error.message == "Vertex AI API has not been used"
    listed = gcp.ApiError.parse(404, json.dumps([{"error": {"message": "gone"}}]))
    assert listed.message == "gone"
    assert gcp.ApiError.parse(502, "<html>Bad gateway</html>").message == "<html>Bad gateway</html>"


def test_tofu_commands() -> None:
    assert gcp.tofu_commands(yes=False) == [
        ["tofu", "-chdir=deploy", "init", "-input=false"],
        ["tofu", "-chdir=deploy", "apply"],
    ]
    assert gcp.tofu_commands(yes=True)[1][-2:] == ["-auto-approve", "-input=false"]
